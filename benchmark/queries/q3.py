"""Q3: share of human PRs merged in the window that were reviewed

A review counts only if a human other than the PR author wrote it.
"""

from __future__ import annotations

from .common import (
    HUMAN,
    NOT_PARENT_AUTHOR,
    all_of,
    any_of,
    composite_all,
    count_all,
    distinct,
    esql_rows,
    esql_window,
    has_parent,
    human_prs,
    in_index,
    in_repo,
    index_name,
    reference_prs,
    relation,
    search_all,
    share,
    window_filter,
)


def _answer(merged: int, reviewed: int) -> dict:
    return {"merged": merged, "reviewed": reviewed, "share": share(reviewed, merged)}


def reference(data, repo_id: int) -> dict:
    prs = reference_prs(data, repo_id, "merged_at")
    authors = {k: p["author_id"] for k, p in prs.items()}
    reviewed = {
        r["pr_key"]
        for r in data.records("review", repo_id)
        if not r["author_is_bot"]
        and authors.get(r["pr_key"]) not in (None, r["author_id"])
    }
    return _answer(len(authors), len(reviewed))


def informative(answer: dict) -> bool:
    return answer["merged"] > 0 and answer["reviewed"] > 0


def _join(prs: list[dict], reviewers: list[dict]) -> dict:
    """The answer from the merged PRs and each PR's human reviewers"""
    authors = {p["pr_key"]: p["author_id"] for p in prs}
    reviewed = {
        b["key"]["pr"]
        for b in reviewers
        if authors.get(b["key"]["pr"]) not in (None, b["key"]["who"])
    }
    return _answer(len(authors), len(reviewed))


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, n1 = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        human_prs(repo_id, "merged_at"),
        ["pr_key", "author_id"],
        "pr_key",
    )
    reviewers, n2 = composite_all(
        es,
        index_name("s1", tier, "review"),
        all_of(in_repo(repo_id), HUMAN),
        {"pr": "pr_key", "who": "author_id"},
    )
    return _join(prs, reviewers), n1 + n2


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, reviews = (index_name("s2", tier, e) for e in ("pull_request", "review"))
    resp = es.search(
        index=f"{prs},{reviews}",
        size=0,
        query=all_of(
            in_repo(repo_id),
            any_of(
                all_of(in_index(prs), window_filter("merged_at"), HUMAN),
                all_of(
                    in_index(reviews),
                    window_filter("parent_merged_at"),
                    {"term": {"parent_author_is_bot": False}},
                    HUMAN,
                    NOT_PARENT_AUTHOR,
                ),
            ),
        ),
        aggs={
            "merged": {"filter": in_index(prs)},
            "reviewed": {
                "filter": in_index(reviews),
                "aggs": {"prs": distinct("pr_key")},
            },
        },
    )
    found = resp["aggregations"]
    merged = found["merged"]["doc_count"]
    return _answer(merged, len(found["reviewed"]["prs"]["buckets"])), 1


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, n = search_all(
        es,
        index_name("s3", tier, "pull_request"),
        human_prs(repo_id, "merged_at"),
        ["pr_key", "author_id", "reviews.author_id", "reviews.author_is_bot"],
        "pr_key",
    )
    reviewed = sum(
        any(
            not r["author_is_bot"] and r["author_id"] != p["author_id"]
            for r in p.get("reviews", ())
        )
        for p in prs
    )
    return _answer(len(prs), reviewed), n


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs = index_name("s4", tier, "pull_request")
    reviewed = esql_rows(
        es,
        f"""
        FROM {index_name("s4", tier, "review")}
        | WHERE repo_id == {repo_id} AND author_is_bot == false
        | RENAME author_id AS reviewer_id
        | KEEP pr_key, reviewer_id
        | LOOKUP JOIN {prs} ON pr_key
        | WHERE author_is_bot == false AND reviewer_id != author_id
          AND {esql_window("merged_at")}
        | STATS reviews = COUNT(*) BY pr_key
        | STATS reviewed = COUNT(*)""",
    )
    # Needs no join, so no ES|QL
    merged = count_all(es, prs, human_prs(repo_id, "merged_at"))
    return _answer(merged, reviewed[0]["reviewed"] if reviewed else 0), 2


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    index = index_name("s5", tier, "review")
    merged = human_prs(repo_id, "merged_at")
    prs, n1 = search_all(
        es,
        index,
        all_of(merged, relation("pull_request")),
        ["pr_key", "author_id"],
        "pr_key",
    )
    reviewers, n2 = composite_all(
        es,
        index,
        all_of(in_repo(repo_id), HUMAN, relation("review"), has_parent(merged)),
        {"pr": "pr_key", "who": "author_id"},
    )
    return _join(prs, reviewers), n1 + n2
