"""Where each tier's files live: data/<tier>/{records,bulk,replay}

Commands find these folders from --tier, so one tier's data cannot be used under
another tier's name. Raw downloads are shared by every tier.
"""

from __future__ import annotations

from pathlib import Path

SELECT_DIR = Path(__file__).parent / "select"
DATA = Path("data")


def tier_dir(tier: str, kind: str, data: Path = DATA) -> Path:
    return data / tier / kind
