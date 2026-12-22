"""Q2: time from PR opened to first response, per PR

A response is the earliest comment or review by a human other than the PR author.
Covers human PRs opened in the window. An unanswered PR maps to None.
"""

from __future__ import annotations

from .common import (
    WINDOW_END,
    WINDOW_START,
    composite_all,
    esql_rows,
    in_window,
    index_name,
    keep_earliest,
    search_all,
    seconds_between,
    window_filter,
)

_CHILDREN = (
    ("comment", "parent_key", "created_at", [{"term": {"parent_type": "pr"}}]),
    ("review", "pr_key", "submitted_at", []),
)


def _pr_filter(repo_id: int) -> dict:
    return {
        "bool": {
            "filter": [
                {"term": {"repo_id": repo_id}},
                window_filter(),
                {"term": {"author_is_bot": False}},
            ]
        }
    }


def _finish(prs: dict, first: dict) -> dict:
    return {
        k: (seconds_between(p["created_at"], first[k]) if k in first else None)
        for k, p in sorted(prs.items())
    }


def reference(data, repo_id: int) -> dict:
    prs = {
        p["pr_key"]: p
        for p in data.records("pull_request", repo_id)
        if in_window(p["created_at"]) and not p["author_is_bot"]
    }
    first: dict = {}
    items = [
        (c["parent_key"], c, "created_at")
        for c in data.records("comment", repo_id)
        if c["parent_type"] == "pr"
    ] + [(r["pr_key"], r, "submitted_at") for r in data.records("review", repo_id)]
    for k, item, tf in items:
        if (pr := prs.get(k)) and not item["author_is_bot"]:
            if item["author_id"] != pr["author_id"]:
                keep_earliest(first, k, item[tf])
    return _finish(prs, first)


def informative(answer: dict) -> bool:
    return any(v is not None for v in answer.values())


def _pr_list(es, layout, tier, repo_id):
    hits, n = search_all(
        es,
        index_name(layout, tier, "pull_request"),
        _pr_filter(repo_id),
        ["pr_key", "author_id", "created_at"],
        "pr_key",
    )
    return {h["_source"]["pr_key"]: h["_source"] for h in hits}, n


def _s1(es, tier, repo_id):
    prs, n = _pr_list(es, "s1", tier, repo_id)
    first: dict = {}
    for entity, key_field, time_field, extra in _CHILDREN:
        buckets, m = composite_all(
            es,
            index_name("s1", tier, entity),
            {
                "bool": {
                    "filter": [
                        {"term": {"repo_id": repo_id}},
                        {"term": {"author_is_bot": False}},
                        *extra,
                    ]
                }
            },
            [
                {"pr": {"terms": {"field": key_field}}},
                {"who": {"terms": {"field": "author_id"}}},
            ],
            {"t": {"min": {"field": time_field}}},
        )
        n += m
        for b in buckets:
            if (pr := prs.get(b["key"]["pr"])) and b["key"]["who"] != pr["author_id"]:
                keep_earliest(first, b["key"]["pr"], b["t"]["value_as_string"])
    return prs, first, n


def _s2(es, tier, repo_id):
    prs, n = _pr_list(es, "s2", tier, repo_id)
    not_self = {
        "script": {
            "script": {
                "source": "doc['author_id'].value != doc['parent_author_id'].value"
            }
        }
    }
    first: dict = {}
    for entity, key_field, time_field, extra in _CHILDREN:
        buckets, m = composite_all(
            es,
            index_name("s2", tier, entity),
            {
                "bool": {
                    "filter": [
                        {"term": {"repo_id": repo_id}},
                        {"term": {"author_is_bot": False}},
                        {"term": {"parent_author_is_bot": False}},
                        window_filter("parent_created_at"),
                        not_self,
                        *extra,
                    ]
                }
            },
            [{"pr": {"terms": {"field": key_field}}}],
            {"t": {"min": {"field": time_field}}},
        )
        n += m
        for b in buckets:
            keep_earliest(first, b["key"]["pr"], b["t"]["value_as_string"])
    return prs, first, n


def _s3(es, tier, repo_id):
    hits, n = search_all(
        es,
        index_name("s3", tier, "pull_request"),
        _pr_filter(repo_id),
        [
            "pr_key",
            "author_id",
            "created_at",
            "comments.author_id",
            "comments.author_is_bot",
            "comments.created_at",
            "reviews.author_id",
            "reviews.author_is_bot",
            "reviews.submitted_at",
        ],
        "pr_key",
    )
    prs, first = {}, {}
    for h in hits:
        pr = h["_source"]
        prs[pr["pr_key"]] = pr
        for child, tf in (("comments", "created_at"), ("reviews", "submitted_at")):
            for c in pr.get(child, ()):
                if not c["author_is_bot"] and c["author_id"] != pr["author_id"]:
                    keep_earliest(first, pr["pr_key"], c[tf])
    return prs, first, n


def with_prs(layout: str, es, tier, repo_id):
    """(answer, PRs, requests) for S1 to S3. Q4 needs both the answer and the PRs, and
    fetching the PRs again would time a request that no client needs to make."""
    fetch = {"s1": _s1, "s2": _s2, "s3": _s3}[layout]
    prs, first, n = fetch(es, tier, repo_id)
    return _finish(prs, first), prs, n


def s1(es, tier, repo_id):
    answer, _, n = with_prs("s1", es, tier, repo_id)
    return answer, n


def s2(es, tier, repo_id):
    answer, _, n = with_prs("s2", es, tier, repo_id)
    return answer, n


def s3(es, tier, repo_id):
    answer, _, n = with_prs("s3", es, tier, repo_id)
    return answer, n


def s4(es, tier, repo_id):
    c, r, p = (
        index_name("s4", tier, "comment"),
        index_name("s4", tier, "review"),
        index_name("s4", tier, "pull_request"),
    )
    window = (
        f'created_at >= TO_DATETIME("{WINDOW_START}") '
        f'AND created_at < TO_DATETIME("{WINDOW_END}")'
    )
    answered = esql_rows(
        es,
        f"""
        FROM {c},{r}
        | WHERE repo_id == {int(repo_id)} AND author_is_bot == false
          AND (parent_type == "pr" OR parent_type IS NULL)
        | EVAL pr_key = COALESCE(parent_key, pr_key),
        responded_at = COALESCE(created_at, submitted_at)
        | RENAME author_id AS responder_id
        | KEEP pr_key, responder_id, responded_at
        | LOOKUP JOIN {p} ON pr_key
        | WHERE author_is_bot == false AND responder_id != author_id AND {window}
        | STATS first_response = MIN(responded_at) BY pr_key, created_at
        | EVAL seconds = DATE_DIFF("seconds", created_at, first_response)
        | KEEP pr_key, seconds
        | LIMIT 10000""",
    )
    all_prs = esql_rows(
        es,
        f"""
        FROM {p}
        | WHERE repo_id == {int(repo_id)} AND author_is_bot == false AND {window}
        | KEEP pr_key
        | LIMIT 10000""",
    )
    secs = {row["pr_key"]: row["seconds"] for row in answered}
    return {k: secs.get(k) for k in sorted(r["pr_key"] for r in all_prs)}, 2
