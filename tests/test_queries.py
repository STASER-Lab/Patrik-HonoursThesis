import importlib
from types import SimpleNamespace

import pytest

from benchmark.queries import contributors, q1, q2, q3, q4, q5, q6, q7, q8, q9
from benchmark.queries.common import (
    ESQL_LIMIT,
    EsqlRowLimit,
    composite_all,
    distinct,
    esql_rows,
    search_all,
)
from benchmark.repositories import QUERIES
from ingest.load.mappings import LAYOUTS

from .factories import write_records

PR = {
    "repo_id": 10,
    "author_id": 1,
    "author_is_bot": False,
    "created_at": "2024-01-10T10:00:00Z",
}


def _fake_es(n_rows: int):
    res = {"columns": [{"name": "x"}], "values": [[i] for i in range(n_rows)]}
    return SimpleNamespace(esql=SimpleNamespace(query=lambda query: res))


def test_esql_rows_under_the_limit():
    assert esql_rows(_fake_es(2), "FROM x") == [{"x": 0}, {"x": 1}]


def test_esql_rows_at_the_limit_raises():
    with pytest.raises(EsqlRowLimit):
        esql_rows(_fake_es(ESQL_LIMIT), "FROM x")


def test_search_reads_every_page():
    docs = [{"_source": {"k": i}, "sort": [i]} for i in range(5)]

    def search(size, search_after=(-1,), **kw):
        return {"hits": {"hits": docs[search_after[0] + 1 :][:size]}}

    found, requests = search_all(SimpleNamespace(search=search), "x", {}, [], "k", 2)
    assert [d["k"] for d in found] == [0, 1, 2, 3, 4] and requests == 3


def test_composite_aggregation_reads_every_page():
    def search(aggs, **kw):
        page = aggs["c"]["composite"]
        start = page.get("after", {"n": 0})["n"]
        end = min(start + page["size"], 5)
        buckets = [{"key": i} for i in range(start, end)]
        return {"aggregations": {"c": {"buckets": buckets, "after_key": {"n": end}}}}

    es = SimpleNamespace(search=search)
    buckets, requests = composite_all(es, "x", {}, {"n": "number"}, page=2)
    assert [b["key"] for b in buckets] == [0, 1, 2, 3, 4] and requests == 3


class FakeData:
    def __init__(self, **entities):
        self.entities = entities

    def records(self, entity, repo_id):
        return [r for r in self.entities.get(entity, []) if r["repo_id"] == repo_id]


def _pr_comment(key, author_id, created_at, is_bot=False):
    return {
        "repo_id": 10,
        "parent_type": "pr",
        "parent_key": key,
        "author_id": author_id,
        "author_is_bot": is_bot,
        "created_at": created_at,
    }


def test_q1_counts_issues_and_prs_per_month_in_window():
    d = FakeData(
        issue=[
            {"repo_id": 10, "created_at": "2024-01-05T00:00:00Z"},
            {"repo_id": 10, "created_at": "2024-01-20T00:00:00Z"},
            {"repo_id": 10, "created_at": "2023-12-31T23:59:59Z"},
            {"repo_id": 11, "created_at": "2024-01-05T00:00:00Z"},
        ],
        pull_request=[
            {"repo_id": 10, "created_at": "2024-01-31T23:59:59Z"},
            {"repo_id": 10, "created_at": "2024-03-01T00:00:00Z"},
            {"repo_id": 10, "created_at": "2025-01-01T00:00:00Z"},
        ],
    )
    assert q1.reference(d, 10) == {
        "2024-01": {"issues": 2, "prs": 1},
        "2024-03": {"issues": 0, "prs": 1},
    }


def test_q2_first_response_rules():
    d = FakeData(
        pull_request=[
            {**PR, "pr_key": "10/1"},
            {**PR, "pr_key": "10/2"},
            {**PR, "pr_key": "10/3", "author_is_bot": True},
            {**PR, "pr_key": "10/4", "created_at": "2023-12-01T00:00:00Z"},
        ],
        comment=[
            _pr_comment("10/1", 1, "2024-01-10T10:01:00Z"),
            _pr_comment("10/1", 3, "2024-01-10T10:02:00Z", is_bot=True),
            _pr_comment("10/1", 2, "2024-01-10T11:00:00Z"),
        ],
        review=[
            {
                **PR,
                "pr_key": "10/1",
                "author_id": 4,
                "submitted_at": "2024-01-10T10:30:00Z",
            }
        ],
    )
    assert q2.reference(d, 10) == {"10/1": 1800, "10/2": None}


def test_q3_counts_only_human_merged_prs_reviewed_by_others():
    merged = "2024-01-10T12:00:00Z"
    d = FakeData(
        pull_request=[
            {**PR, "pr_key": "10/1", "merged_at": merged},
            {**PR, "pr_key": "10/2", "merged_at": merged},
            {**PR, "pr_key": "10/3", "merged_at": None},
            {**PR, "pr_key": "10/4", "merged_at": merged, "author_is_bot": True},
        ],
        review=[
            {"repo_id": 10, "pr_key": "10/1", "author_id": 2, "author_is_bot": False},
            {"repo_id": 10, "pr_key": "10/2", "author_id": 1, "author_is_bot": False},
            {"repo_id": 10, "pr_key": "10/2", "author_id": 3, "author_is_bot": True},
        ],
    )
    assert q3.reference(d, 10) == {"merged": 2, "reviewed": 1, "share": 0.5}


def test_activity_ignores_bots_and_outside_window():
    d = FakeData(
        issue=[
            {**PR, "created_at": "2024-01-01T00:00:00Z"},
            {**PR, "created_at": "2023-06-01T00:00:00Z"},
        ],
        comment=[
            {
                **PR,
                "author_id": 2,
                "author_is_bot": True,
                "created_at": "2024-01-02T00:00:00Z",
            },
            {**PR, "created_at": "2024-01-01T00:00:00Z"},
        ],
    )
    assert contributors.reference(d, 10) == {1: [1704067200]}


def test_s3_activity_reads_every_page():
    """Lost pages would change Q4 and Q5 only for the busiest repositories"""
    data = {"own": [1, 2, 3], "comments": [4], "reviews": []}

    def search(aggs, **kw):
        out = {}
        for k, agg in aggs.items():
            human = agg["aggs"]["human"]
            start = human["aggs"]["c"]["composite"].get("after", {"n": 0})["n"]
            rows = [{"key": {"who": 7, "t": t * 1000}} for t in data[k][start:][:2]]
            c = {"buckets": rows, "after_key": {"n": start + 2}}
            out[k] = {"human": {"c": c}}
        return {"aggregations": out}

    es = SimpleNamespace(search=search)
    assert contributors.activity(es, "s3", "dev", 10, page=2) == ({7: [1, 2, 3, 4]}, 2)


def test_q4_labels_first_time_by_earlier_activity():
    d = FakeData(
        pull_request=[
            {**PR, "pr_key": "10/1", "author_id": 1},
            {**PR, "pr_key": "10/2", "author_id": 5},
        ],
        issue=[{**PR, "author_id": 5, "created_at": "2024-01-05T00:00:00Z"}],
        comment=[
            _pr_comment("10/1", 9, "2024-01-10T10:10:00Z"),
            _pr_comment("10/2", 9, "2024-01-10T11:00:00Z"),
        ],
    )
    assert q4.reference(d, 10) == {
        "first_time": {"prs": 1, "answered": 1, "median_seconds": 600},
        "regular": {"prs": 1, "answered": 1, "median_seconds": 3600},
    }


@pytest.mark.parametrize(
    ("layout", "searches"), [("s1", 3), ("s2", 3), ("s3", 1), ("s5", 2)]
)
def test_q4_fetches_the_pr_list_once(monkeypatch, layout, searches):
    calls = []

    def search(**kw):
        calls.append(kw)
        if "aggs" in kw:  # comments, reviews: no responses
            return {"aggregations": {"c": {"buckets": []}}}
        hit = {"_source": {**PR, "pr_key": "10/1"}, "sort": ["10/1"]}
        return {"hits": {"hits": [hit]}}

    times = {1: [contributors.epoch(PR["created_at"])]}
    monkeypatch.setattr(contributors, "activity", lambda *a: (times, 2))
    es = SimpleNamespace(search=search)
    answer, requests = getattr(q4, layout)(es, "dev", 10)
    assert answer["first_time"] == {"prs": 1, "answered": 0, "median_seconds": None}
    assert len(calls) == searches and requests == searches + 2


def test_q5_cohorts_and_90_day_return():
    d = FakeData(
        comment=[
            _pr_comment("10/9", 1, "2024-01-05T00:00:00Z"),
            _pr_comment("10/9", 1, "2024-03-01T00:00:00Z"),
            _pr_comment("10/9", 2, "2024-01-20T00:00:00Z"),
            _pr_comment("10/9", 2, "2024-06-01T00:00:00Z"),
            _pr_comment("10/9", 3, "2024-10-02T00:00:00Z"),
        ]
    )
    assert q5.reference(d, 10) == {
        "2024-01": {"newcomers": 2, "returned": 1, "share": 0.5}
    }


def test_q6_issue_closed_via_merged_pr():
    issue = {
        "repo_id": 10,
        "created_at": "2024-01-01T00:00:00Z",
        "closed_at": "2024-01-03T00:00:00Z",
    }
    d = FakeData(
        issue=[
            {**issue, "issue_key": "10/1"},
            {**issue, "issue_key": "10/2"},
            {**issue, "issue_key": "10/3", "closed_at": None},
            {**issue, "issue_key": "10/4"},
        ],
        pull_request=[
            {"repo_id": 10, "pr_key": "10/5", "merged_at": "2024-01-02T00:00:00Z"},
            {"repo_id": 10, "pr_key": "10/6", "merged_at": "2024-01-01T12:00:00Z"},
            {"repo_id": 10, "pr_key": "10/7", "merged_at": None},
        ],
        link=[
            {"repo_id": 10, "pr_key": p, "issue_key": i, "target_type": "issue"}
            for p, i in (
                ("10/5", "10/1"),
                ("10/6", "10/1"),
                ("10/7", "10/4"),
                ("10/5", "10/3"),
            )
        ],
    )
    assert q6.reference(d, 10) == {
        "closed": 3,
        "via_pr": 1,
        "share": 0.3333,
        "median_seconds_to_merge": 43200,
    }


def test_q7_merged_prs_that_close_an_issue():
    merged = "2024-02-01T00:00:00Z"
    d = FakeData(
        pull_request=[
            {**PR, "pr_key": "10/1", "merged_at": merged},
            {**PR, "pr_key": "10/2", "merged_at": merged},
            {**PR, "pr_key": "10/3", "merged_at": merged},
            {**PR, "pr_key": "10/4", "merged_at": "2023-12-01T00:00:00Z"},
            {**PR, "pr_key": "10/5", "merged_at": None},
            {**PR, "pr_key": "10/6", "merged_at": merged},
            {**PR, "pr_key": "10/7", "merged_at": merged},
            {**PR, "pr_key": "10/8", "merged_at": merged, "author_is_bot": True},
        ],
        link=[
            {"repo_id": 10, "pr_key": "10/1", "target_type": "issue"},
            {"repo_id": 10, "pr_key": "10/2", "target_type": "pr"},
            {"repo_id": 10, "pr_key": "10/3", "target_type": "unknown"},
            {"repo_id": 10, "pr_key": "10/4", "target_type": "issue"},
            {"repo_id": 10, "pr_key": "10/5", "target_type": "issue"},
            {"repo_id": 10, "pr_key": "10/6", "target_type": "issue"},
            {"repo_id": 10, "pr_key": "10/6", "target_type": "issue"},
            {"repo_id": 10, "pr_key": "10/8", "target_type": "issue"},
        ],
    )
    assert q7.reference(d, 10) == {"merged": 5, "closing": 2, "share": 0.4}


def test_q8_counts_human_prs_with_a_human_mention():
    def comment(key, body, **kw):
        return {**_pr_comment(key, 2, "2024-01-10T11:00:00Z", **kw), "body": body}

    d = FakeData(
        pull_request=[
            {**PR, "pr_key": "10/1"},
            {**PR, "pr_key": "10/2"},
            {**PR, "pr_key": "10/3"},
            {**PR, "pr_key": "10/4", "author_is_bot": True},
            {**PR, "pr_key": "10/5", "created_at": "2023-12-01T00:00:00Z"},
        ],
        comment=[
            comment("10/1", "Add a test"),
            comment("10/1", "Test again"),
            comment("10/2", "pytest failed"),
            comment("10/2", None),
            comment("10/3", "test passed", is_bot=True),
            comment("10/4", "test"),
            comment("10/5", "test"),
            {**comment("10/6", "test"), "parent_type": "issue"},
        ],
    )
    assert q8.reference(d, 10) == {"prs": 3, "mentioning": 1, "share": 0.3333}


def test_q8_splits_words_as_elasticsearch_does():
    """Expected values come from Lucene's StandardAnalyzer"""
    for text in ("Test.", "test-case", "(test)", "1.test", "test:1", "数据test数据"):
        assert q8.mentions(text), text
    for text in (
        "tests",
        "unit_test",
        "test2",
        "test.py",
        "a.test",
        "test's",
        "test를",
    ):
        assert not q8.mentions(text), text


def test_q9_counts_comments_over_every_repository(tmp_path):
    def comment(key, at="2024-03-05T00:00:00Z", bot=False, kind="pr"):
        c = {"parent_key": key, "created_at": at, "author_is_bot": bot}
        return c | {"parent_type": kind}

    prs = [("1/1", True), ("2/1", False)]
    write_records(
        tmp_path, "pull_request", [{"pr_key": k, "author_is_bot": b} for k, b in prs]
    )
    comments = [
        comment("1/1"),
        comment("2/1"),
        comment("2/1", "2024-04-01T00:00:00Z"),
        comment("2/1", "2025-01-01T00:00:00Z"),
        comment("2/1", bot=True),
        comment("1/1", kind="issue"),
    ]
    write_records(tmp_path, "comment", comments)
    answer = q9.reference(SimpleNamespace(records_dir=tmp_path), 0)
    assert answer == {
        "2024-03": {"human": 1, "bot": 1},
        "2024-04": {"human": 1, "bot": 0},
    }
    assert q9.informative(answer)


class _Empty(dict):
    """An aggregation result with nothing in it, whatever its name"""

    def __missing__(self, key):
        empty = {"buckets": [], "doc_count": 0, "value": None}
        return empty[key] if key in empty else _Empty()


def _requests(query: str, layout: str) -> tuple[list[dict], list[str]]:
    """The searches and the ES|QL that one query sends, when nothing matches"""
    searches, esql = [], []

    def search(**kw):
        searches.append(kw)
        hits = {"hits": [], "total": {"value": 0}}
        return {"hits": hits, "aggregations": _Empty()}

    def run_esql(query):
        esql.append(query)
        names = ("merged", "closing")
        return {"columns": [{"name": n} for n in names], "values": [[0, 0]]}

    es = SimpleNamespace(search=search, esql=SimpleNamespace(query=run_esql))
    module = importlib.import_module(f"benchmark.queries.{query}")
    try:
        getattr(module, layout)(es, "dev", 10)
    except KeyError:  # the made-up ES|QL row lacks this query's columns
        assert esql
    return searches, esql


def _holds(node, name: str) -> bool:
    if isinstance(node, dict):
        return name in node or any(_holds(v, name) for v in node.values())
    return isinstance(node, list) and any(_holds(v, name) for v in node)


def test_distinct_reads_only_the_matching_documents():
    """The default reads every value in the index, which made S2 slower as tiers grew"""
    assert distinct("pr_key")["terms"]["execution_hint"] == "map"


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("query", QUERIES)
def test_layouts_are_queried_by_the_same_rules(query, layout):
    """Or a difference between queries looks like one between layouts. Only S3 needs a
    date filter inside an aggregation, because a nested child and its parent are in the
    window independently."""
    searches, esql = _requests(query, layout)
    assert searches or esql
    for search in searches:
        assert _holds(search["query"], "repo_id")
        if layout != "s3":
            assert not _holds(search.get("aggs", {}), "range")
    assert not esql or layout == "s4"
    assert all("LOOKUP JOIN" in q for q in esql), "needs no join, so no ES|QL"
