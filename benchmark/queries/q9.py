"""Q9: human comments on PRs per month in the window, by whether a bot or a human
opened the PR, across every repository of the tier

The only query that is not about one repository. `repo_id` is accepted, so that every
query is called the same way, but not used.
"""

from __future__ import annotations

from collections import defaultdict

from ingest.load.build_bulk import read_records

from .common import (
    WINDOW_END,
    WINDOW_START,
    esql_rows,
    in_window,
    index_name,
    search_all,
    window_filter,
)

# Elasticsearch's own limits: hits per page, and values in one `terms` filter
PAGE = 10_000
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
    {"term": {"author_is_bot": False}},
    window_filter(),
]


def _per_month(field: str = "created_at") -> dict:
    return {
        "date_histogram": {
            "field": field,
            "calendar_interval": "month",
            "format": "yyyy-MM",
            "min_doc_count": 1,
        }
    }


def s1(es, tier, repo_id):
    """Every comment is counted per month, then the comments on bots' PRs. Those PRs'
    keys are fetched and sent back as filters, as many at once as Elasticsearch
    allows."""
    comments = index_name("s1", tier, "comment")

    def monthly(*filters) -> dict[str, int]:
        resp = es.search(
            index=comments,
            size=0,
            query={"bool": {"filter": [*_COMMENTS, *filters]}},
            aggs={"m": _per_month()},
        )
        buckets = resp["aggregations"]["m"]["buckets"]
        return {b["key_as_string"]: b["doc_count"] for b in buckets}

    hits, requests = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        {"bool": {"filter": [{"term": {"author_is_bot": True}}]}},
        ["pr_key"],
        "pr_key",
        PAGE,
    )
    keys = [h["_source"]["pr_key"] for h in hits]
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


def s2(es, tier, repo_id):
    resp = es.search(
        index=index_name("s2", tier, "comment"),
        size=0,
        query={"bool": {"filter": _COMMENTS}},
        aggs={
            "opener": {
                "terms": {"field": "parent_author_is_bot"},
                "aggs": {"m": _per_month()},
            }
        },
    )
    counts = _empty()
    for o in resp["aggregations"]["opener"]["buckets"]:
        for m in o["m"]["buckets"]:
            counts[m["key_as_string"]][_opener(bool(o["key"]))] = m["doc_count"]
    return _shape(counts), 1


def s3(es, tier, repo_id):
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
                                "filter": {
                                    "bool": {
                                        "filter": [
                                            {"term": {"comments.author_is_bot": False}},
                                            window_filter("comments.created_at"),
                                        ]
                                    }
                                },
                                "aggs": {"m": _per_month("comments.created_at")},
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


def s4(es, tier, repo_id):
    comment = index_name("s4", tier, "comment")
    pr = index_name("s4", tier, "pull_request")
    rows = esql_rows(
        es,
        f"""
        FROM {comment}
        | WHERE parent_type == "pr" AND author_is_bot == false
          AND created_at >= TO_DATETIME("{WINDOW_START}")
          AND created_at < TO_DATETIME("{WINDOW_END}")
        | EVAL month = DATE_FORMAT("yyyy-MM", created_at)
        | RENAME parent_key AS pr_key
        | KEEP pr_key, month
        | LOOKUP JOIN {pr} ON pr_key
        | STATS n = COUNT(*) BY month, author_is_bot
        | LIMIT 10000""",
    )
    counts = _empty()
    for r in rows:
        counts[r["month"]][_opener(r["author_is_bot"])] = r["n"]
    return _shape(counts), 1
