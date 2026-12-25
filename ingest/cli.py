"""Command-line options that several commands share"""

from __future__ import annotations

import argparse
from pathlib import Path

from .load.mappings import LAYOUTS
from .paths import DATA, SELECT_DIR


def layout_list(text: str) -> tuple[str, ...]:
    """Argument type for --layouts: comma-separated layouts"""
    layouts = tuple(text.split(","))
    if unknown := [s for s in layouts if s not in LAYOUTS]:
        raise argparse.ArgumentTypeError(f"unknown {unknown}, choose from {LAYOUTS}")
    return layouts


def add_layouts(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--layouts",
        type=layout_list,
        default=LAYOUTS,
        help="comma-separated (default: all)",
    )


def add_data(p: argparse.ArgumentParser, kind: str) -> None:
    p.add_argument(
        "--data",
        type=Path,
        default=DATA,
        help=f"folder holding <tier>/{kind}, on a fast local disk when timing matters",
    )


def add_buckets(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--buckets",
        type=int,
        default=1,
        help="work on N groups of repositories one at a time, to bound memory",
    )
    p.add_argument(
        "--work",
        type=Path,
        help="existing folder for temporary files (default: the output folder)",
    )


def check_buckets(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.buckets < 1:
        p.error("--buckets must be at least 1")
    if args.work and not args.work.is_dir():
        p.error(f"--work is not an existing folder: {args.work}")


def read_repo_list(path: Path | None) -> set[int] | None:
    """Repository ids, one per line. None, for no list, keeps every repository."""
    return None if path is None else {int(x) for x in path.read_text().split()}


def require_repo_list(
    p: argparse.ArgumentParser, tier: str, repos: Path | None
) -> None:
    """Stop if `tier` has a repository list and --repos was left out. Every repository
    would be kept, under the name of a tier that holds only some."""
    tier_list = SELECT_DIR / f"{tier}.txt"
    if repos is None and tier_list.exists():
        p.error(f"tier {tier} has a repository list: add --repos {tier_list}")
