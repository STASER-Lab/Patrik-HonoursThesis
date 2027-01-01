"""Each person's activity times in a repository: issues, PRs, comments and reviews by
humans in the window, as sorted epoch seconds per author id
"""

from __future__ import annotations

from collections import defaultdict

from .common import (
    HUMAN,
    PAGE,
    all_of,
    any_of,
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
    """`reference` from any layout, as (answer, requests). One request aggregates
    all kinds of activity, and is repeated only for those with more pages."""
    if layout == "s3":  # comments and reviews are nested in their parent
        fields = {"": "created_at", "comments": "created_at", "reviews": "submitted_at"}
        entities: tuple[str, ...] = ("issue", "pull_request")
        # A child in the window can have a parent outside it, or a bot's, so only the
        # aggregations can filter further
        query = in_repo(repo_id)
    else:  # only reviews have a submitted_at, and they have no created_at
        fields = {"": "created_at", "reviews": "submitted_at"}
        entities = tuple(WRITTEN_AT)
        written = any_of(*(window_filter(f) for f in fields.values()))
        query = all_of(in_repo(repo_id), HUMAN, written)
    times: dict = defaultdict(set)
    requests = 0
    after: dict = dict.fromkeys(fields)
    while after:
        aggs = {}
        for kind in after:
            path = kind if layout == "s3" else ""
            c = _times_agg(path, fields[kind], after[kind], page)
            aggs[kind or "own"] = (
                _humans_in_window(path, fields[kind], c) if layout == "s3" else c
            )
        resp = es.search(
            index=index_names(layout, tier, *entities), size=0, query=query, aggs=aggs
        )
        requests += 1
        more = {}
        for kind in after:
            found = resp["aggregations"][kind or "own"]
            if layout == "s3":
                found = found["human"]["c"]
            for b in found["buckets"]:
                times[b["key"]["who"]].add(epoch(b["key"]["t"]))
            if len(found["buckets"]) == page:
                more[kind] = found["after_key"]
        after = more
    return _finish(times), requests


def _times_agg(path: str, field: str, after: dict | None, page: int) -> dict:
    """Each person's times in `field`. Documents without the field are skipped."""
    prefix = f"{path}." if path else ""
    keys = {"who": f"{prefix}author_id", "t": f"{prefix}{field}"}
    return {"composite": composite(keys, page, after)}


def _humans_in_window(path: str, field: str, agg: dict) -> dict:
    """S3 only: `agg` over what humans wrote in the window, of the documents themselves
    or of the children nested under `path`"""
    prefix = f"{path}." if path else ""
    human = {
        "filter": all_of(
            {"term": {f"{prefix}author_is_bot": False}},
            window_filter(f"{prefix}{field}"),
        ),
        "aggs": {"c": agg},
    }
    # Both hold {"human": ...}: every document matches, or its nested children
    scope = {"nested": {"path": path}} if path else {"filter": {"match_all": {}}}
    return scope | {"aggs": {"human": human}}
