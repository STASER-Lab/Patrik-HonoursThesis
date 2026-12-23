"""Q8: share of human PRs opened in the window with a human comment mentioning "test"

The only full-text query: it searches the analyzed words of the comments' text.
"""

from __future__ import annotations

import re

from .common import (
    WINDOW_END,
    WINDOW_START,
    composite_all,
    esql_rows,
    in_window,
    index_name,
    search_all,
    share,
    window_filter,
)
from .q2 import _pr_filter

WORD = "test"

# Elasticsearch's standard analyzer splits text into words by Unicode's rules. A letter,
# digit or underscore next to the word makes it another word (pytest, unit_test), and so
# does a letter behind one of _JOINERS (test.py, test's). Chinese and Japanese
# characters never join it.
_CJK = r"\u3040-\u30ff\u3400-\u9fff"
_CHARACTER = rf"[^\W{_CJK}]"
_LETTER = rf"[^\W\d_{_CJK}]"
_JOINERS = "[.:'’·]"
_MENTION = re.compile(
    rf"(?<!{_CHARACTER})(?<!{_LETTER}{_JOINERS}){WORD}"
    rf"(?!{_CHARACTER})(?!{_JOINERS}{_LETTER})",
    re.IGNORECASE,
)


def mentions(text: str | None) -> bool:
    return bool(text and _MENTION.search(text))


def _answer(prs: int, mentioning: int) -> dict:
    return {"prs": prs, "mentioning": mentioning, "share": share(mentioning, prs)}


def reference(data, repo_id: int) -> dict:
    prs = {
        p["pr_key"]
        for p in data.records("pull_request", repo_id)
        if in_window(p["created_at"]) and not p["author_is_bot"]
    }
    mentioning = {
        c["parent_key"]
        for c in data.records("comment", repo_id)
        if c["parent_key"] in prs and not c["author_is_bot"] and mentions(c["body"])
    }
    return _answer(len(prs), len(mentioning))


def informative(answer: dict) -> bool:
    return answer["mentioning"] > 0


def s1(es, tier, repo_id):
    hits, n = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        _pr_filter(repo_id),
        ["pr_key"],
        "pr_key",
    )
    prs = {h["_source"]["pr_key"] for h in hits}
    buckets, m = composite_all(
        es,
        index_name("s1", tier, "comment"),
        {
            "bool": {
                "filter": [
                    {"term": {"repo_id": repo_id}},
                    {"term": {"parent_type": "pr"}},
                    {"term": {"author_is_bot": False}},
                    {"match": {"body": WORD}},
                ]
            }
        },
        [{"pr": {"terms": {"field": "parent_key"}}}],
        {},
    )
    return _answer(len(prs), len(prs & {b["key"]["pr"] for b in buckets})), n + m


def s2(es, tier, repo_id):
    pr_idx = index_name("s2", tier, "pull_request")
    comment_idx = index_name("s2", tier, "comment")
    resp = es.search(
        index=f"{pr_idx},{comment_idx}",
        size=0,
        query={"term": {"repo_id": repo_id}},
        aggs={
            "opened": {
                "filter": {
                    "bool": {
                        "filter": [
                            {"term": {"_index": pr_idx}},
                            window_filter(),
                            {"term": {"author_is_bot": False}},
                        ]
                    }
                }
            },
            "mentioning": {
                "filter": {
                    "bool": {
                        "filter": [
                            {"term": {"_index": comment_idx}},
                            {"term": {"parent_type": "pr"}},
                            window_filter("parent_created_at"),
                            {"term": {"parent_author_is_bot": False}},
                            {"term": {"author_is_bot": False}},
                            {"match": {"body": WORD}},
                        ]
                    }
                },
                # Kept under search.max_buckets (65,536). A repository with more
                # matching keys would be undercounted
                "aggs": {"prs": {"terms": {"field": "parent_key", "size": 65_000}}},
            },
        },
    )
    a = resp["aggregations"]
    return _answer(a["opened"]["doc_count"], len(a["mentioning"]["prs"]["buckets"])), 1


def s3(es, tier, repo_id):
    resp = es.search(
        index=index_name("s3", tier, "pull_request"),
        size=0,
        track_total_hits=True,
        query=_pr_filter(repo_id),
        aggs={
            "mentioning": {
                "filter": {
                    "nested": {
                        "path": "comments",
                        "query": {
                            "bool": {
                                "filter": [
                                    {"term": {"comments.author_is_bot": False}},
                                    {"match": {"comments.body": WORD}},
                                ]
                            }
                        },
                    }
                }
            }
        },
    )
    prs = resp["hits"]["total"]["value"]
    return _answer(prs, resp["aggregations"]["mentioning"]["doc_count"]), 1


def s4(es, tier, repo_id):
    comment = index_name("s4", tier, "comment")
    pr = index_name("s4", tier, "pull_request")
    human_prs = (
        f'author_is_bot == false AND created_at >= TO_DATETIME("{WINDOW_START}") '
        f'AND created_at < TO_DATETIME("{WINDOW_END}")'
    )
    num = esql_rows(
        es,
        f"""
        FROM {comment}
        | WHERE MATCH(body, "{WORD}") AND repo_id == {int(repo_id)}
          AND parent_type == "pr" AND author_is_bot == false
        | RENAME parent_key AS pr_key
        | KEEP pr_key
        | LOOKUP JOIN {pr} ON pr_key
        | WHERE {human_prs}
        | STATS comments = COUNT(*) BY pr_key
        | STATS mentioning = COUNT(*)
        | LIMIT 10000""",
    )
    den = esql_rows(
        es,
        f"""
        FROM {pr}
        | WHERE repo_id == {int(repo_id)} AND {human_prs}
        | STATS prs = COUNT(*)
        | LIMIT 10000""",
    )
    return _answer(den[0]["prs"], num[0]["mentioning"] if num else 0), 2
