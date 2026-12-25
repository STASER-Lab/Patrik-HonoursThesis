"""Small helpers shared by the ingest and benchmark commands"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

BULK_ERRORS = "errors,items.*.error"


def get(obj: Any, dotted: str) -> Any:
    """`get(event, "repo.id")` is event["repo"]["id"], or None if any part is absent"""
    for key in dotted.split("."):
        obj = obj.get(key) if isinstance(obj, dict) else None
    return obj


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


def bulk_errors(response) -> list[dict]:
    """The errors in a bulk response requested with filter_path=BULK_ERRORS"""
    results = (next(iter(item.values())) for item in response.get("items", ()))
    return [r["error"] for r in results if r.get("error")]
