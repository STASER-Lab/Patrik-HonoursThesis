"""Q4: median time to first response (Q2) for first-time vs regular PR authors

An author is first-time if they had no activity in the repository before opening
the PR. Activity before the window is not seen.
"""

from __future__ import annotations

import statistics

from . import contributors, q2
from .common import reference_prs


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
    times, n2 = contributors.activity(es, layout, tier, repo_id)
    return _answer(_first_time(prs, times), responses), n1 + n2


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s1", tier, repo_id)


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s2", tier, repo_id)


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s3", tier, repo_id)


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s4", tier, repo_id)


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    return _dsl(es, "s5", tier, repo_id)
