"""Q9: human comments on PRs per month in the window, by whether a bot or a human
opened the PR, across every repository of the tier

The only query that is not about one repository. `repo_id` is accepted, so that every
query is called the same way, but not used.
"""

from __future__ import annotations

from collections import defaultdict

from ingest.load.build_bulk import read_records

from .common import (
    HUMAN,
    all_of,
    esql_rows,
    esql_window,
    has_parent,
    in_window,
    index_name,
    per_month,
    search_all,
    window_filter,
)

# Elasticsearch's own limit on the values in one `terms` filter
MAX_TERMS = 65_536


def _empty() -> dict:
    return defaultdict(lambda: {"human": 0, "bot": 0})


def _shape(counts: dict) -> dict:
    return dict(sorted(counts.items()))


def _opener(is_bot: bool) -> str:
    return "bot" if is_bot else "human"


def reference(data, repo_id: int) -> dict:
    """Reads the whole tier's records, holding only the bots' PR keys"""
    bots = {
        p["pr_key"]
        for p in read_records(data.records_dir, "pull_request")
        if p["author_is_bot"]
    }
    counts = _empty()
    for c in read_records(data.records_dir, "comment"):
        if (
            c["parent_type"] == "pr"
            and not c["author_is_bot"]
            and in_window(c["created_at"])
        ):
            counts[c["created_at"][:7]][_opener(c["parent_key"] in bots)] += 1
    return _shape(counts)


def informative(answer: dict) -> bool:
    return any(m["bot"] and m["human"] for m in answer.values())


_COMMENTS = [
    {"term": {"parent_type": "pr"}},
    HUMAN,
    window_filter("created_at"),
]


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    """Every comment is counted per month, then the comments on bots' PRs. Those PRs'
    keys are fetched and sent back as filters, as many at once as Elasticsearch
    allows."""
    comments = index_name("s1", tier, "comment")

    def monthly(*filters: dict) -> dict[str, int]:
        resp = es.search(
            index=comments,
            size=0,
            query=all_of(*_COMMENTS, *filters),
            aggs={"m": per_month("created_at")},
        )
        buckets = resp["aggregations"]["m"]["buckets"]
        return {b["key_as_string"]: b["doc_count"] for b in buckets}

    prs, requests = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        all_of({"term": {"author_is_bot": True}}),
        ["pr_key"],
        "pr_key",
    )
    keys = [p["pr_key"] for p in prs]
    counts = _empty()
    for month, n in monthly().items():
        counts[month]["human"] = n
    requests += 1
    for i in range(0, len(keys), MAX_TERMS):
        on_bots = monthly({"terms": {"parent_key": keys[i : i + MAX_TERMS]}})
        requests += 1
        for month, n in on_bots.items():
            counts[month]["bot"] += n
            counts[month]["human"] -= n
    return _shape(counts), requests


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_name("s2", tier, "comment"),
        size=0,
        query=all_of(*_COMMENTS),
        aggs={
            "opener": {
                "terms": {"field": "parent_author_is_bot"},
                "aggs": {"m": per_month("created_at")},
            }
        },
    )
    counts = _empty()
    for o in resp["aggregations"]["opener"]["buckets"]:
        for m in o["m"]["buckets"]:
            counts[m["key_as_string"]][_opener(bool(o["key"]))] = m["doc_count"]
    return _shape(counts), 1


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_name("s3", tier, "pull_request"),
        size=0,
        aggs={
            "opener": {
                "terms": {"field": "author_is_bot"},
                "aggs": {
                    "comments": {
                        "nested": {"path": "comments"},
                        "aggs": {
                            "human": {
                                "filter": all_of(
                                    {"term": {"comments.author_is_bot": False}},
                                    window_filter("comments.created_at"),
                                ),
                                "aggs": {"m": per_month("comments.created_at")},
                            }
                        },
                    }
                },
            }
        },
    )
    counts = _empty()
    for o in resp["aggregations"]["opener"]["buckets"]:
        for m in o["comments"]["human"]["m"]["buckets"]:
            counts[m["key_as_string"]][_opener(bool(o["key"]))] = m["doc_count"]
    return _shape(counts), 1


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    rows = esql_rows(
        es,
        f"""
        FROM {index_name("s4", tier, "comment")}
        | WHERE parent_type == "pr" AND author_is_bot == false
          AND {esql_window("created_at")}
        | EVAL month = DATE_FORMAT("yyyy-MM", created_at)
        | RENAME parent_key AS pr_key
        | KEEP pr_key, month
        | LOOKUP JOIN {index_name("s4", tier, "pull_request")} ON pr_key
        | STATS n = COUNT(*) BY month, author_is_bot""",
    )
    counts = _empty()
    for r in rows:
        counts[r["month"]][_opener(r["author_is_bot"])] = r["n"]
    return _shape(counts), 1


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_name("s5", tier, "comment"),
        size=0,
        query=all_of(*_COMMENTS),
        aggs={
            "all": per_month("created_at"),
            "on_bots": {
                "filter": has_parent({"term": {"author_is_bot": True}}),
                "aggs": {"m": per_month("created_at")},
            },
        },
    )
    counts = _empty()
    for m in resp["aggregations"]["all"]["buckets"]:
        counts[m["key_as_string"]]["human"] = m["doc_count"]
    for m in resp["aggregations"]["on_bots"]["m"]["buckets"]:
        counts[m["key_as_string"]]["bot"] = m["doc_count"]
        counts[m["key_as_string"]]["human"] -= m["doc_count"]
    return _shape(counts), 1
