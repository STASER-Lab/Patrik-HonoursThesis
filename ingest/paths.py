"""Where each tier's files live: data/<tier>/{records,bulk,replay}

Commands find these folders from --tier, so one tier's data cannot be used under
another tier's name. Raw downloads are shared by every tier.
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Iterator
from pathlib import Path

SELECT_DIR = Path(__file__).parent / "select"
DATA = Path("data")


def tier_dir(tier: str, kind: str, data: Path = DATA) -> Path:
    return data / tier / kind


def timed_reads(batches: Iterator, waited: list[float]) -> Iterator:
    """The same batches, adding to `waited[0]` the seconds spent getting them. Loads
    and replays report it: from a slow disk, their speed would be the disk's."""
    while True:
        start = time.perf_counter()
        batch = next(batches, None)
        waited[0] += time.perf_counter() - start
        if batch is None:
            return
        yield batch


def require_repo_list(
    p: argparse.ArgumentParser, tier: str, repos: Path | None
) -> None:
    """Stop if `tier` has a repository list and --repos was left out. Every repository
    would be kept, under the name of a tier that holds only some."""
    tier_list = SELECT_DIR / f"{tier}.txt"
    if repos is None and tier_list.exists():
        p.error(f"tier {tier} has a repository list: add --repos {tier_list}")
