"""Where each tier's files live: data/<tier>/{records,bulk,replay}

Commands find these folders from --tier, so one tier's data cannot be used under
another tier's name. Raw downloads are shared by every tier.
"""

from __future__ import annotations

import argparse
from pathlib import Path

SELECT_DIR = Path(__file__).parent / "select"


def tier_dir(tier: str, kind: str) -> Path:
    return Path("data") / tier / kind


def require_repo_list(
    p: argparse.ArgumentParser, tier: str, repos: Path | None
) -> None:
    """Stop if `tier` has a repository list and --repos was left out. Every repository
    would be kept, under the name of a tier that holds only some."""
    tier_list = SELECT_DIR / f"{tier}.txt"
    if repos is None and tier_list.exists():
        p.error(f"tier {tier} has a repository list: add --repos {tier_list}")
