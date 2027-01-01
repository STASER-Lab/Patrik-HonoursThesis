"""Query window, filters and pagination shared by every query"""

from __future__ import annotations

from datetime import datetime

from ingest.load.mappings import index_name

WINDOW_START = "2024-01-01T00:00:00Z"
WINDOW_END = "2025-01-01T00:00:00Z"  # queries only ever run on the 2024 data
ESQL_LIMIT = 10_000  # esql.query.result_truncation_max_size default
# Hits or buckets per request: the most hits Elasticsearch returns by default
PAGE = 10_000

HUMAN = {"term": {"author_is_bot": False}}
CLOSING_LINK = {"term": {"target_type": "issue"}}
HAS_CLOSING_LINK = {
    "nested": {"path": "links", "query": {"term": {"links.target_type": "issue"}}}
}
# S2 only: the author of a comment or review did not open its parent
NOT_PARENT_AUTHOR = {
    "script": {
        "script": {"source": "doc['author_id'].value != doc['parent_author_id'].value"}
    }
}


def index_names(layout: str, tier: str, *entities: str) -> str:
    """The indexes that hold `entities`, as one request names them"""
    return ",".join(dict.fromkeys(index_name(layout, tier, e) for e in entities))


def in_window(ts: str | None) -> bool:
    """Compares strings, so `ts` must be in GH Archive's UTC format:
    YYYY-MM-DDTHH:MM:SSZ"""
    return ts is not None and WINDOW_START <= ts < WINDOW_END


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def seconds_between(start: str, end: str) -> int:
    return int((parse_time(end) - parse_time(start)).total_seconds())


def share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def keep_earliest(first: dict, key, at) -> None:
    first[key] = min(at, first.get(key, at))


def reference_prs(data, repo_id: int, time_field: str) -> dict[str, dict]:
    """The records of the PRs that `human_prs` finds, by key"""
    return {
        p["pr_key"]: p
        for p in data.records("pull_request", repo_id)
        if in_window(p[time_field]) and not p["author_is_bot"]
    }


def all_of(*filters: dict) -> dict:
    return {"bool": {"filter": list(filters)}}


def any_of(*filters: dict) -> dict:
    return {"bool": {"should": list(filters), "minimum_should_match": 1}}


def in_index(name: str) -> dict:
    return {"term": {"_index": name}}


def in_repo(repo_id: int) -> dict:
    return {"term": {"repo_id": repo_id}}


def window_filter(field: str) -> dict:
    return {"range": {field: {"gte": WINDOW_START, "lt": WINDOW_END}}}


def human_prs(repo_id: int, time_field: str) -> dict:
    """PRs a human opened in one repository, with `time_field` in the window"""
    return all_of(in_repo(repo_id), window_filter(time_field), HUMAN)


def relation(*names: str) -> dict:
    """S5 only: documents of these kinds. All share one index."""
    return {"terms": {"relation": list(names)}}


def has_parent(*filters: dict) -> dict:
    """S5 only: children of the PRs that pass `filters`"""
    return {"has_parent": {"parent_type": "pull_request", "query": all_of(*filters)}}


def has_child(kind: str, *filters: dict) -> dict:
    """S5 only: PRs with a child of this kind that passes `filters`"""
    return {"has_child": {"type": kind, "query": all_of(*filters)}}


def esql_window(field: str) -> str:
    return (
        f'{field} >= TO_DATETIME("{WINDOW_START}") '
        f'AND {field} < TO_DATETIME("{WINDOW_END}")'
    )


def distinct(field: str) -> dict:
    """One bucket per value. The size stays under search.max_buckets (65,536): a
    repository with more values would be undercounted.

    `map` counts from the matching documents only. By default, Elasticsearch goes
    through every value in the index, so one repository is slower in a larger tier."""
    return {"terms": {"field": field, "size": 65_000, "execution_hint": "map"}}


def per_month(field: str) -> dict:
    return {
        "date_histogram": {
            "field": field,
            "calendar_interval": "month",
            "format": "yyyy-MM",
            "min_doc_count": 1,
        }
    }


def search_all(
    es, index: str, query: dict, source: list[str], sort_field: str, page: int = PAGE
) -> tuple[list[dict], int]:
    """Every document for `query` as (documents, requests), paged with search_after.

    `sort_field` must be unique per document, or pages can skip or repeat documents.
    """
    docs, requests, after = [], 0, None
    while True:
        resp = es.search(
            index=index,
            query=query,
            _source=source,
            size=page,
            sort=[{sort_field: "asc"}],
            **({"search_after": after} if after else {}),
        )
        requests += 1
        batch = resp["hits"]["hits"]
        docs.extend(h["_source"] for h in batch)
        if len(batch) < page:
            return docs, requests
        after = batch[-1]["sort"]


def count_all(es, index: str, query: dict) -> int:
    """How many documents match `query`, in one request"""
    resp = es.search(index=index, size=0, track_total_hits=True, query=query)
    return resp["hits"]["total"]["value"]


def composite(keys: dict[str, str], page: int, after: dict | None) -> dict:
    """One page of a composite aggregation: a bucket per combination of the fields in
    `keys` (name in the bucket's key -> field)"""
    sources = [{name: {"terms": {"field": field}}} for name, field in keys.items()]
    return {"size": page, "sources": sources} | ({"after": after} if after else {})


def composite_all(
    es,
    index: str,
    query: dict,
    keys: dict[str, str],
    aggs: dict | None = None,
    page: int = PAGE,
) -> tuple[list[dict], int]:
    """Every composite aggregation bucket as (buckets, requests)"""
    buckets, requests, after = [], 0, None
    while True:
        resp = es.search(
            index=index,
            size=0,
            query=query,
            aggs={"c": {"composite": composite(keys, page, after), "aggs": aggs or {}}},
        )
        requests += 1
        agg = resp["aggregations"]["c"]
        buckets.extend(agg["buckets"])
        if len(agg["buckets"]) < page or not (after := agg.get("after_key")):
            return buckets, requests


class EsqlRowLimit(RuntimeError):
    """An ES|QL answer was cut off at the row limit, so it is not exact. This is a
    limit of the layout (RQ1 "not supported"), not a wrong answer."""


def esql_rows(es, query: str) -> list[dict]:
    """Run ES|QL and return rows as dicts. A full page of ESQL_LIMIT rows cannot be
    told apart from a truncated one, so it raises EsqlRowLimit."""
    resp = es.esql.query(query=f"{query} | LIMIT {ESQL_LIMIT}")
    rows = resp["values"]
    if len(rows) >= ESQL_LIMIT:
        raise EsqlRowLimit(f"ES|QL returned {len(rows)} rows, the row limit was hit")
    columns = [c["name"] for c in resp["columns"]]
    return [dict(zip(columns, row, strict=True)) for row in rows]
