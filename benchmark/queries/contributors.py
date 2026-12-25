"""Each person's activity times in a repository: issues, PRs, comments and reviews by
humans in the window, as sorted epoch seconds per author id
"""

from __future__ import annotations

from collections import defaultdict

from .common import (
    HUMAN,
    all_of,
    composite,
    composite_all,
    in_repo,
    in_window,
    index_name,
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


def _collect(times: dict, buckets: list[dict]) -> None:
    for b in buckets:
        times[b["key"]["who"]].add(epoch(b["key"]["t"]))


def flat_indexes(es, layout: str, tier: str, repo_id: int) -> tuple[dict, int]:
    """For layouts with one index per entity: S1 and S2"""
    times: dict = defaultdict(set)
    requests = 0
    for index, field in (
        (index_names(layout, tier, "issue", "pull_request", "comment"), "created_at"),
        (index_name(layout, tier, "review"), "submitted_at"),
    ):
        buckets, n = composite_all(
            es,
            index,
            all_of(in_repo(repo_id), HUMAN, window_filter(field)),
            {"who": "author_id", "t": field},
        )
        requests += n
        _collect(times, buckets)
    return _finish(times), requests


def nested(es, tier: str, repo_id: int, page: int = 1000) -> tuple[dict, int]:
    """For S3, where comments and reviews are nested in their parent. One request
    aggregates all three, and is repeated only for those with more pages."""
    fields = {"own": "created_at", "comments": "created_at", "reviews": "submitted_at"}
    times: dict = defaultdict(set)
    requests = 0
    after: dict = dict.fromkeys(fields)
    while after:
        resp = es.search(
            index=index_names("s3", tier, "issue", "pull_request"),
            size=0,
            query=in_repo(repo_id),
            aggs={k: _nested_agg(k, fields[k], after[k], page) for k in after},
        )
        requests += 1
        more = {}
        for k in after:
            found = resp["aggregations"][k]["human"]["c"]
            _collect(times, found["buckets"])
            if len(found["buckets"]) == page:
                more[k] = found["after_key"]
        after = more
    return _finish(times), requests


def _nested_agg(path: str, field: str, after: dict | None, page: int) -> dict:
    """Each human's activity times in the issues and PRs themselves ("own") or in the
    children nested under `path`"""
    if path == "own":
        prefix, scope = "", {"filter": {"match_all": {}}}
    else:
        prefix, scope = f"{path}.", {"nested": {"path": path}}
    keys = {"who": f"{prefix}author_id", "t": f"{prefix}{field}"}
    human = {
        "filter": all_of(
            {"term": {f"{prefix}author_is_bot": False}},
            window_filter(f"{prefix}{field}"),
        ),
        "aggs": {"c": {"composite": composite(keys, page, after)}},
    }
    return scope | {"aggs": {"human": human}}
