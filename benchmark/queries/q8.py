"""Q8: share of human PRs opened in the window with a human comment mentioning "test"

The only full-text query: it searches the analyzed words of the comments' text.
"""

from __future__ import annotations

import re

from .common import (
    HUMAN,
    all_of,
    composite_all,
    distinct,
    esql_rows,
    esql_window,
    has_child,
    human_prs,
    in_repo,
    index_name,
    reference_prs,
    relation,
    search_all,
    share,
    window_filter,
)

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
    prs = reference_prs(data, repo_id, "created_at")
    mentioning = {
        c["parent_key"]
        for c in data.records("comment", repo_id)
        if c["parent_type"] == "pr"
        and c["parent_key"] in prs
        and not c["author_is_bot"]
        and mentions(c["body"])
    }
    return _answer(len(prs), len(mentioning))


def informative(answer: dict) -> bool:
    return answer["mentioning"] > 0


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    found, n1 = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        human_prs(repo_id, "created_at"),
        ["pr_key"],
        "pr_key",
    )
    buckets, n2 = composite_all(
        es,
        index_name("s1", tier, "comment"),
        all_of(
            in_repo(repo_id),
            {"term": {"parent_type": "pr"}},
            HUMAN,
            {"match": {"body": WORD}},
        ),
        {"pr": "parent_key"},
    )
    prs = {p["pr_key"] for p in found}
    mentioning = {b["key"]["pr"] for b in buckets} & prs
    return _answer(len(prs), len(mentioning)), n1 + n2


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, comments = (index_name("s2", tier, e) for e in ("pull_request", "comment"))
    resp = es.search(
        index=f"{prs},{comments}",
        size=0,
        query=in_repo(repo_id),
        aggs={
            "opened": {
                "filter": all_of(
                    {"term": {"_index": prs}}, window_filter("created_at"), HUMAN
                )
            },
            "mentioning": {
                "filter": all_of(
                    {"term": {"_index": comments}},
                    {"term": {"parent_type": "pr"}},
                    window_filter("parent_created_at"),
                    {"term": {"parent_author_is_bot": False}},
                    HUMAN,
                    {"match": {"body": WORD}},
                ),
                "aggs": {"prs": distinct("parent_key")},
            },
        },
    )
    found = resp["aggregations"]
    opened = found["opened"]["doc_count"]
    return _answer(opened, len(found["mentioning"]["prs"]["buckets"])), 1


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    human_mention = all_of(
        {"term": {"comments.author_is_bot": False}},
        {"match": {"comments.body": WORD}},
    )
    resp = es.search(
        index=index_name("s3", tier, "pull_request"),
        size=0,
        track_total_hits=True,
        query=human_prs(repo_id, "created_at"),
        aggs={
            "mentioning": {
                "filter": {"nested": {"path": "comments", "query": human_mention}}
            }
        },
    )
    opened = resp["hits"]["total"]["value"]
    return _answer(opened, resp["aggregations"]["mentioning"]["doc_count"]), 1


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs = index_name("s4", tier, "pull_request")
    human_pr = f"author_is_bot == false AND {esql_window('created_at')}"
    mentioning = esql_rows(
        es,
        f"""
        FROM {index_name("s4", tier, "comment")}
        | WHERE MATCH(body, "{WORD}") AND repo_id == {repo_id}
          AND parent_type == "pr" AND author_is_bot == false
        | RENAME parent_key AS pr_key
        | KEEP pr_key
        | LOOKUP JOIN {prs} ON pr_key
        | WHERE {human_pr}
        | STATS comments = COUNT(*) BY pr_key
        | STATS mentioning = COUNT(*)""",
    )
    opened = esql_rows(
        es,
        f"""
        FROM {prs}
        | WHERE repo_id == {repo_id} AND {human_pr}
        | STATS prs = COUNT(*)""",
    )
    return _answer(
        opened[0]["prs"], mentioning[0]["mentioning"] if mentioning else 0
    ), 2


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    human_mention = has_child(
        "pr_comment", in_repo(repo_id), HUMAN, {"match": {"body": WORD}}
    )
    resp = es.search(
        index=index_name("s5", tier, "pull_request"),
        size=0,
        track_total_hits=True,
        query=all_of(human_prs(repo_id, "created_at"), relation("pull_request")),
        aggs={"mentioning": {"filter": human_mention}},
    )
    opened = resp["hits"]["total"]["value"]
    return _answer(opened, resp["aggregations"]["mentioning"]["doc_count"]), 1
