"""Q4: median time to first response (Q2) for first-time vs regular PR authors

An author is first-time if they had no activity in the repository before opening
the PR. Activity before the window is not seen.
"""

from __future__ import annotations

import statistics

from . import contributors, q2
from .common import (
    esql_rows,
    esql_window,
    index_name,
    index_names,
    reference_prs,
)


def _answer(first_time: dict[str, bool], responses: dict) -> dict:
    """From each PR's author group and its seconds to a first response"""
    out = {}
    for group, flag in (("first_time", True), ("regular", False)):
        prs = [k for k, first in first_time.items() if first == flag]
        answered = [responses[k] for k in prs if responses.get(k) is not None]
        out[group] = {
            "prs": len(prs),
            "answered": len(answered),
            "median_seconds": statistics.median(answered) if answered else None,
        }
    return out


def _first_time(prs: dict, times: dict) -> dict[str, bool]:
    return {
        k: times[p["author_id"]][0] == contributors.epoch(p["created_at"])
        for k, p in prs.items()
    }


def reference(data, repo_id: int) -> dict:
    prs = reference_prs(data, repo_id, "created_at")
    times = contributors.reference(data, repo_id)
    return _answer(_first_time(prs, times), q2.reference(data, repo_id))


def informative(answer: dict) -> bool:
    return all(g["answered"] > 0 for g in answer.values())


def _dsl(es, layout: str, tier: str, repo_id: int) -> tuple[dict, int]:
    responses, prs, n1 = q2.with_prs(layout, es, tier, repo_id)
    if layout == "s3":
        times, n2 = contributors.nested(es, tier, repo_id)
    else:
        times, n2 = contributors.flat_indexes(es, layout, tier, repo_id)
    return _answer(_first_time(prs, times), responses), n1 + n2


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s1", tier, repo_id)


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s2", tier, repo_id)


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s3", tier, repo_id)


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    responses, n = q2.s4(es, tier, repo_id)
    rows = esql_rows(
        es,
        f"""
        FROM {index_names("s4", tier, *contributors.WRITTEN_AT)} METADATA _index
        | WHERE repo_id == {repo_id} AND author_is_bot == false
        | EVAL t = COALESCE(created_at, submitted_at)
        | WHERE {esql_window("t")}
        | KEEP _index, pr_key, author_id, t
        | INLINE STATS first_at = MIN(t) BY author_id
        | WHERE _index == "{index_name("s4", tier, "pull_request")}"
        | EVAL first_time = first_at == t
        | KEEP pr_key, first_time""",
    )
    # first_at == t counts same-second activity as first-time, as _first_time does
    first_time = {
        r["pr_key"]: r["first_time"] for r in rows if r["pr_key"] in responses
    }
    return _answer(first_time, responses), n + 1
