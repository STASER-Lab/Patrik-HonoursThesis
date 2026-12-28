"""Transform step 5: link PRs to the issues their body closes

A closing reference is a GitHub closing keyword (close, fix, resolve and their
forms) followed by an issue reference.
"""

from __future__ import annotations

import re
from collections import Counter

from .fold import Folder, key

KEYWORDS = ("close", "fix", "resolve")

# People also type numbers too large for Elasticsearch to store (over 18 digits). (?a:)
# limits the keywords to plain letters
_REFERENCE = re.compile(
    r"""
    (?<![\w-]) (?P<keyword> (?a: close[sd]? | fix(?:e[sd])? | resolve[sd]? ) ) \s*:?\s*
    (?:
        https?://github\.com/ (?P<url_repo> [\w.-]+/[\w.-]+ )
        /(?:issues|pull)/ (?P<url_number> \d{1,18} )
      |
        (?P<repo> [\w.-]+/[\w.-]+ )? \# (?P<number> \d{1,18} )
    )
    (?!\d)
    """,
    re.IGNORECASE | re.VERBOSE,
)


def find_references(body: str | None) -> list[tuple[str, str | None, int]]:
    """Each closing reference as (keyword, repository if named, number)"""
    references = []
    for m in _REFERENCE.finditer(body or ""):
        keyword = next(k for k in KEYWORDS if m["keyword"].lower().startswith(k))
        number = int(m["url_number"] or m["number"])
        references.append((keyword, m["url_repo"] or m["repo"], number))
    return references


def links_for(
    pr: dict, repo_name: str, issues: dict, prs: dict, stats: Counter | None = None
) -> dict[str, dict]:
    """The links one PR's body makes, by link key.

    `issues` and `prs` decide each link's target_type. Cross-repository and self
    references are skipped. Shared by the batch build and the update replay.
    """
    stats = Counter() if stats is None else stats
    links: dict[str, dict] = {}
    references = find_references(pr.get("body"))
    stats["prs_with_references"] += bool(references)
    for keyword, repo, number in references:
        if repo is not None and repo.lower() != repo_name:
            stats["cross_repo_skipped"] += 1
            continue
        target = key(pr["repo_id"], number)
        if target == pr["pr_key"]:
            stats["self_reference_skipped"] += 1
            continue
        link_key = f"{pr['pr_key']}->{number}"
        if link_key in links:
            stats["duplicate_skipped"] += 1
            continue
        if target in issues:
            target_type = "issue"
        else:
            target_type = "pr" if target in prs else "unknown"
        links[link_key] = {
            "link_key": link_key,
            "repo_id": pr["repo_id"],
            "pr_key": pr["pr_key"],
            "issue_key": target,
            "number": number,
            "keyword": keyword,
            "target_type": target_type,
        }
        stats[f"target_{target_type}"] += 1
    return links


def add_links(folder: Folder) -> dict[str, int]:
    """Add a link for each number a PR body closes in its own repository.

    Run only once every event is folded: a link's target_type depends on which issues
    and PRs exist.
    """
    repositories, links = folder.records["repository"], folder.records["link"]
    issues, prs = folder.records["issue"], folder.records["pull_request"]
    stats: Counter[str] = Counter()
    for pr in prs.values():
        repo_name = repositories[pr["repo_id"]]["name"].lower()
        links.update(links_for(pr, repo_name, issues, prs, stats))
    stats["links"] = len(links)
    return dict(stats)
