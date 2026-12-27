"""Q2: time from PR opened to first response, per PR

A response is the earliest comment or review by a human other than the PR author.
Covers human PRs opened in the window. An unanswered PR maps to None.
"""

from __future__ import annotations

from .common import (
    HUMAN,
    NOT_PARENT_AUTHOR,
    all_of,
    composite_all,
    esql_rows,
    esql_window,
    has_parent,
    human_prs,
    in_repo,
    index_name,
    index_names,
    keep_earliest,
    reference_prs,
    relation,
    search_all,
    seconds_between,
    window_filter,
)

# Entity, field with its PR, field with its time, and the filters that find it
_RESPONSES = (
    ("comment", "parent_key", "created_at", [{"term": {"parent_type": "pr"}}]),
    ("review", "pr_key", "submitted_at", []),
)


def _finish(prs: dict, first: dict) -> dict:
    return {
        k: (seconds_between(p["created_at"], first[k]) if k in first else None)
        for k, p in sorted(prs.items())
    }


def reference(data, repo_id: int) -> dict:
    prs = reference_prs(data, repo_id, "created_at")
    first: dict = {}
    for entity, key_field, time_field, _ in _RESPONSES:
        for r in data.records(entity, repo_id):
            if r.get("parent_type") == "issue":
                continue
            pr = prs.get(r[key_field])
            if pr and not r["author_is_bot"] and r["author_id"] != pr["author_id"]:
                keep_earliest(first, pr["pr_key"], r[time_field])
    return _finish(prs, first)


def informative(answer: dict) -> bool:
    return any(v is not None for v in answer.values())


def _pr_list(es, layout: str, tier: str, repo_id: int) -> tuple[dict, int]:
    prs, n = search_all(
        es,
        index_name(layout, tier, "pull_request"),
        all_of(human_prs(repo_id, "created_at"), relation("pull_request"))
        if layout == "s5"
        else human_prs(repo_id, "created_at"),
        ["pr_key", "author_id", "created_at"],
        "pr_key",
    )
    return {p["pr_key"]: p for p in prs}, n


def _s1(es, tier: str, repo_id: int) -> tuple[dict, dict, int]:
    prs, requests = _pr_list(es, "s1", tier, repo_id)
    first: dict = {}
    for entity, key_field, time_field, only_prs in _RESPONSES:
        buckets, n = composite_all(
            es,
            index_name("s1", tier, entity),
            all_of(in_repo(repo_id), HUMAN, *only_prs),
            {"pr": key_field, "who": "author_id"},
            {"t": {"min": {"field": time_field}}},
        )
        requests += n
        for b in buckets:
            pr = prs.get(b["key"]["pr"])
            if pr and b["key"]["who"] != pr["author_id"]:
                keep_earliest(first, pr["pr_key"], b["t"]["value_as_string"])
    return prs, first, requests


def _s2(es, tier: str, repo_id: int) -> tuple[dict, dict, int]:
    prs, requests = _pr_list(es, "s2", tier, repo_id)
    first: dict = {}
    for entity, key_field, time_field, only_prs in _RESPONSES:
        buckets, n = composite_all(
            es,
            index_name("s2", tier, entity),
            all_of(
                in_repo(repo_id),
                HUMAN,
                {"term": {"parent_author_is_bot": False}},
                window_filter("parent_created_at"),
                NOT_PARENT_AUTHOR,
                *only_prs,
            ),
            {"pr": key_field},
            {"t": {"min": {"field": time_field}}},
        )
        requests += n
        for b in buckets:
            keep_earliest(first, b["key"]["pr"], b["t"]["value_as_string"])
    return prs, first, requests


def _s3(es, tier: str, repo_id: int) -> tuple[dict, dict, int]:
    found, requests = search_all(
        es,
        index_name("s3", tier, "pull_request"),
        human_prs(repo_id, "created_at"),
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
    prs = {p["pr_key"]: p for p in found}
    first: dict = {}
    for k, pr in prs.items():
        for child, time_field in (
            ("comments", "created_at"),
            ("reviews", "submitted_at"),
        ):
            for c in pr.get(child, ()):
                if not c["author_is_bot"] and c["author_id"] != pr["author_id"]:
                    keep_earliest(first, k, c[time_field])
    return prs, first, requests


def _s5(es, tier: str, repo_id: int) -> tuple[dict, dict, int]:
    prs, requests = _pr_list(es, "s5", tier, repo_id)
    buckets, n = composite_all(
        es,
        index_name("s5", tier, "comment"),
        all_of(
            in_repo(repo_id),
            HUMAN,
            relation("pr_comment", "review"),
            has_parent(human_prs(repo_id, "created_at")),
        ),
        # The join field keeps each child's parent id here
        {"pr": "relation#pull_request", "who": "author_id"},
        {
            "commented": {"min": {"field": "created_at"}},
            "reviewed": {"min": {"field": "submitted_at"}},
        },
    )
    first: dict = {}
    for b in buckets:
        k = b["key"]["pr"].removeprefix("pull_request:")
        if b["key"]["who"] == prs[k]["author_id"]:
            continue
        for kind in ("commented", "reviewed"):
            if b[kind]["value"] is not None:
                keep_earliest(first, k, b[kind]["value_as_string"])
    return prs, first, requests + n


def with_prs(
    layout: str, es, tier: str, repo_id: int
) -> tuple[dict, dict[str, dict], int]:
    """(answer, PRs, requests) for every layout but S4. Q4 needs both the answer and the
    PRs, and fetching the PRs again would time a request no client needs to make."""
    fetch = {"s1": _s1, "s2": _s2, "s3": _s3, "s5": _s5}[layout]
    prs, first, n = fetch(es, tier, repo_id)
    return _finish(prs, first), prs, n


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    answer, _, n = with_prs("s1", es, tier, repo_id)
    return answer, n


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    answer, _, n = with_prs("s2", es, tier, repo_id)
    return answer, n


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    answer, _, n = with_prs("s3", es, tier, repo_id)
    return answer, n


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    prs = index_name("s4", tier, "pull_request")
    opened_in_window = esql_window("created_at")
    answered = esql_rows(
        es,
        f"""
        FROM {index_names("s4", tier, "comment", "review")}
        | WHERE repo_id == {repo_id} AND author_is_bot == false
          AND (parent_type == "pr" OR parent_type IS NULL)
        | EVAL pr_key = COALESCE(parent_key, pr_key),
               responded_at = COALESCE(created_at, submitted_at)
        | RENAME author_id AS responder_id
        | KEEP pr_key, responder_id, responded_at
        | LOOKUP JOIN {prs} ON pr_key
        | WHERE author_is_bot == false AND responder_id != author_id
          AND {opened_in_window}
        | STATS first_response = MIN(responded_at) BY pr_key, created_at
        | EVAL seconds = DATE_DIFF("seconds", created_at, first_response)
        | KEEP pr_key, seconds""",
    )
    opened = esql_rows(
        es,
        f"""
        FROM {prs}
        | WHERE repo_id == {repo_id} AND author_is_bot == false AND {opened_in_window}
        | KEEP pr_key""",
    )
    seconds = {row["pr_key"]: row["seconds"] for row in answered}
    return {k: seconds.get(k) for k in sorted(row["pr_key"] for row in opened)}, 2


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    answer, _, n = with_prs("s5", es, tier, repo_id)
    return answer, n
