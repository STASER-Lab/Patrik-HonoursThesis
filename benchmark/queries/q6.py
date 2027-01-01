"""Q6: share of issues closed in the window that a merged PR's closing keyword
targets, and the median time from the issue opening to that PR's merge

The merge itself may fall outside the window.
"""

from __future__ import annotations

import statistics

from .common import (
    CLOSING_LINK,
    HAS_CLOSING_LINK,
    all_of,
    any_of,
    distinct,
    esql_rows,
    esql_window,
    has_child,
    has_parent,
    in_index,
    in_repo,
    in_window,
    index_name,
    keep_earliest,
    relation,
    search_all,
    share,
    window_filter,
)
from .contributors import epoch


def _answer(closed: int, times: list[int]) -> dict:
    return {
        "closed": closed,
        "via_pr": len(times),
        "share": share(len(times), closed),
        "median_seconds_to_merge": statistics.median(times) if times else None,
    }


def _join(closed: dict[str, int], links: list[dict], merged: dict[str, int]) -> dict:
    """The answer from when each closed issue was opened, the closing links, and when
    each merged PR was merged"""
    first_merge: dict = {}
    for ln in links:
        if ln["issue_key"] in closed and ln["pr_key"] in merged:
            keep_earliest(first_merge, ln["issue_key"], merged[ln["pr_key"]])
    return _answer(len(closed), [at - closed[k] for k, at in first_merge.items()])


def reference(data, repo_id: int) -> dict:
    closed = {
        i["issue_key"]: epoch(i["created_at"])
        for i in data.records("issue", repo_id)
        if in_window(i["closed_at"])
    }
    merged = {
        p["pr_key"]: epoch(p["merged_at"])
        for p in data.records("pull_request", repo_id)
        if p["merged_at"]
    }
    links = [ln for ln in data.records("link", repo_id) if ln["target_type"] == "issue"]
    return _join(closed, links, merged)


def informative(answer: dict) -> bool:
    return answer["via_pr"] > 0


def _closed_issues(es, layout: str, tier: str, repo_id: int) -> tuple[dict, int]:
    issues, n = search_all(
        es,
        index_name(layout, tier, "issue"),
        all_of(
            in_repo(repo_id),
            window_filter("closed_at"),
            *([relation("issue")] if layout == "s5" else []),
        ),
        ["issue_key", "created_at"],
        "issue_key",
    )
    return {i["issue_key"]: epoch(i["created_at"]) for i in issues}, n


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    closed, n1 = _closed_issues(es, "s1", tier, repo_id)
    links, n2 = search_all(
        es,
        index_name("s1", tier, "link"),
        all_of(in_repo(repo_id), CLOSING_LINK),
        ["pr_key", "issue_key"],
        "link_key",
    )
    prs, n3 = search_all(
        es,
        index_name("s1", tier, "pull_request"),
        all_of(in_repo(repo_id), {"term": {"merged": True}}),
        ["pr_key", "merged_at"],
        "pr_key",
    )
    merged = {p["pr_key"]: epoch(p["merged_at"]) for p in prs}
    return _join(closed, links, merged), n1 + n2 + n3


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    issues, links = (index_name("s2", tier, e) for e in ("issue", "link"))
    resp = es.search(
        index=f"{issues},{links}",
        size=0,
        query=all_of(
            in_repo(repo_id),
            any_of(
                all_of(in_index(issues), window_filter("closed_at")),
                all_of(
                    in_index(links),
                    CLOSING_LINK,
                    {"term": {"pr_merged": True}},
                    window_filter("issue_closed_at"),
                ),
            ),
        ),
        aggs={
            "closed": {"filter": in_index(issues)},
            "via_pr": {
                "filter": in_index(links),
                "aggs": {
                    "issues": distinct("issue_key")
                    | {
                        "aggs": {
                            "merge": {"min": {"field": "pr_merged_at"}},
                            "opened": {"min": {"field": "issue_created_at"}},
                        }
                    }
                },
            },
        },
    )
    found = resp["aggregations"]
    times = [
        epoch(b["merge"]["value"]) - epoch(b["opened"]["value"])
        for b in found["via_pr"]["issues"]["buckets"]
    ]
    return _answer(found["closed"]["doc_count"], times), 1


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    closed, n1 = _closed_issues(es, "s3", tier, repo_id)
    prs, n2 = search_all(
        es,
        index_name("s3", tier, "pull_request"),
        all_of(in_repo(repo_id), {"term": {"merged": True}}, HAS_CLOSING_LINK),
        ["pr_key", "merged_at", "links.issue_key", "links.target_type"],
        "pr_key",
    )
    merged = {p["pr_key"]: epoch(p["merged_at"]) for p in prs}
    links = [
        {"pr_key": p["pr_key"], "issue_key": ln["issue_key"]}
        for p in prs
        for ln in p.get("links", ())
        if ln["target_type"] == "issue"
    ]
    return _join(closed, links, merged), n1 + n2


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    issues, links, prs = (
        index_name("s4", tier, e) for e in ("issue", "link", "pull_request")
    )
    # Links to PRs and unmerged PRs give a null merge, which MIN ignores
    rows = esql_rows(
        es,
        f"""
        FROM {issues}
        | WHERE repo_id == {repo_id} AND {esql_window("closed_at")}
        | KEEP issue_key, created_at
        | RENAME created_at AS opened_at
        | LOOKUP JOIN {links} ON issue_key
        | KEEP issue_key, opened_at, pr_key, target_type
        | LOOKUP JOIN {prs} ON pr_key
        | EVAL merge = CASE(target_type == "issue" AND merged_at IS NOT NULL, merged_at)
        | STATS first_merge = MIN(merge) BY issue_key, opened_at
        | EVAL seconds = DATE_DIFF("seconds", opened_at, first_merge)
        | KEEP issue_key, seconds""",
    )
    return _answer(len(rows), [s for r in rows if (s := r["seconds"]) is not None]), 1


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    # A link's parent is its PR, so its issue has to be joined here
    closed, n1 = _closed_issues(es, "s5", tier, repo_id)
    index = index_name("s5", tier, "link")
    is_merged = {"term": {"merged": True}}
    links, n2 = search_all(
        es,
        index,
        all_of(
            in_repo(repo_id),
            CLOSING_LINK,
            has_parent(in_repo(repo_id), is_merged),
        ),
        ["pr_key", "issue_key"],
        "link_key",
    )
    prs, n3 = search_all(
        es,
        index,
        all_of(
            in_repo(repo_id),
            is_merged,
            has_child("link", in_repo(repo_id), CLOSING_LINK),
        ),
        ["pr_key", "merged_at"],
        "pr_key",
    )
    merged = {p["pr_key"]: epoch(p["merged_at"]) for p in prs}
    return _join(closed, links, merged), n1 + n2 + n3
