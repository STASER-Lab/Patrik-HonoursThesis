"""Q5: per monthly cohort of first-time contributors, the share active again within
90 days
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

from . import contributors
from .common import share

LAST_COHORT = "2024-09"  # the last cohort whose 90-day follow-up ends within 2024
FOLLOW_UP = 90 * 86_400  # seconds

informative = bool


def _row(newcomers: int, returned: int) -> dict:
    return {
        "newcomers": newcomers,
        "returned": returned,
        "share": share(returned, newcomers),
    }


def _cohorts(times: dict) -> dict:
    newcomers, returned = Counter(), Counter()
    for ts in times.values():
        cohort = datetime.fromtimestamp(ts[0], UTC).strftime("%Y-%m")
        if cohort <= LAST_COHORT:
            newcomers[cohort] += 1
            returned[cohort] += len(ts) > 1 and ts[1] <= ts[0] + FOLLOW_UP
    return {m: _row(n, returned[m]) for m, n in sorted(newcomers.items())}


def reference(data, repo_id: int) -> dict:
    return _cohorts(contributors.reference(data, repo_id))


def s1(es, tier: str, repo_id: int) -> tuple[dict, int]:
    times, n = contributors.activity(es, "s1", tier, repo_id)
    return _cohorts(times), n


def s2(es, tier: str, repo_id: int) -> tuple[dict, int]:
    times, n = contributors.activity(es, "s2", tier, repo_id)
    return _cohorts(times), n


def s3(es, tier: str, repo_id: int) -> tuple[dict, int]:
    times, n = contributors.activity(es, "s3", tier, repo_id)
    return _cohorts(times), n


def s4(es, tier: str, repo_id: int) -> tuple[dict, int]:
    # Needs no join, so no ES|QL
    times, n = contributors.activity(es, "s4", tier, repo_id)
    return _cohorts(times), n


def s5(es, tier: str, repo_id: int) -> tuple[dict, int]:
    times, n = contributors.activity(es, "s5", tier, repo_id)
    return _cohorts(times), n
