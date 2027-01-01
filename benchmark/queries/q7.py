"""Q7: share of human PRs merged in the window whose body closes at least one issue"""

from __future__ import annotations

from .common import (
    CLOSING_LINK,
    HAS_CLOSING_LINK,
    HUMAN,
    all_of,
    any_of,
    distinct,
    esql_rows,
    esql_window,
    has_child,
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


def _answer(merged: int, closing: int) -> dict:
    return {"merged": merged, "closing": closing, "share": share(closing, merged)}


def reference(data, repo_id: int) -> dict:
    merged = reference_prs(data, repo_id, "merged_at")
    closing = {
        ln["pr_key"]
        for ln in data.records("link", repo_id)
        if ln["target_type"] == "issue" and ln["pr_key"] in merged
    }
    return _answer(len(merged), len(closing))


def informative(answer: dict) -> bool:
    return answer["closing"] > 0


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, n1 = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        human_prs(repo_id, "merged_at"),
        ["pr_key"],
        "pr_key",
    )
    links, n2 = search_all(
        es,
        index_name("s1", tier, "link"),
        all_of(in_repo(repo_id), CLOSING_LINK),
        ["pr_key"],
        "link_key",
    )
    merged = {p["pr_key"] for p in prs}
    closing = {ln["pr_key"] for ln in links} & merged
    return _answer(len(merged), len(closing)), n1 + n2


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, links = (index_name("s2", tier, e) for e in ("pull_request", "link"))
    resp = es.search(
        index=f"{prs},{links}",
        size=0,
        query=all_of(
            in_repo(repo_id),
            any_of(
                all_of(in_index(prs), window_filter("merged_at"), HUMAN),
                all_of(
                    in_index(links),
                    CLOSING_LINK,
                    window_filter("pr_merged_at"),
                    {"term": {"pr_author_is_bot": False}},
                ),
            ),
        ),
        aggs={
            "merged": {"filter": in_index(prs)},
            "closing": {
                "filter": in_index(links),
                "aggs": {"prs": distinct("pr_key")},
            },
        },
    )
    found = resp["aggregations"]
    merged = found["merged"]["doc_count"]
    return _answer(merged, len(found["closing"]["prs"]["buckets"])), 1


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_name("s3", tier, "pull_request"),
        size=0,
        track_total_hits=True,
        query=human_prs(repo_id, "merged_at"),
        aggs={"closing": {"filter": HAS_CLOSING_LINK}},
    )
    merged = resp["hits"]["total"]["value"]
    return _answer(merged, resp["aggregations"]["closing"]["doc_count"]), 1


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    rows = esql_rows(
        es,
        f"""
        FROM {index_name("s4", tier, "pull_request")}
        | WHERE repo_id == {repo_id} AND {esql_window("merged_at")}
          AND author_is_bot == false
        | KEEP pr_key
        | LOOKUP JOIN {index_name("s4", tier, "link")} ON pr_key
        | EVAL closes = CASE(target_type == "issue", 1, 0)
        | STATS closes = MAX(closes) BY pr_key
        | STATS merged = COUNT(*), closing = SUM(closes)""",
    )
    return _answer(rows[0]["merged"], rows[0]["closing"] or 0), 1


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    resp = es.search(
        index=index_name("s5", tier, "pull_request"),
        size=0,
        track_total_hits=True,
        query=all_of(human_prs(repo_id, "merged_at"), relation("pull_request")),
        aggs={"closing": {"filter": has_child("link", in_repo(repo_id), CLOSING_LINK)}},
    )
    merged = resp["hits"]["total"]["value"]
    return _answer(merged, resp["aggregations"]["closing"]["doc_count"]), 1
