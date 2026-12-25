import pytest

from benchmark import check_answers
from benchmark.queries.common import EsqlRowLimit


class FakeQuery:
    s1 = staticmethod(lambda es, tier, repo_id: ({"a": 1}, 1))
    s2 = staticmethod(lambda es, tier, repo_id: ({"a": 2}, 1))

    @staticmethod
    def s3(es, tier, repo_id):
        raise ValueError("boom")

    @staticmethod
    def s4(es, tier, repo_id):
        raise EsqlRowLimit("cut off")


@pytest.mark.parametrize(
    ("layout", "status"),
    [("s1", "pass"), ("s2", "fail"), ("s3", "fail"), ("s4", "limit")],
)
def test_run_one_status(layout, status):
    row = check_answers.run_one(FakeQuery, layout, None, "dev", 10, {"a": 1})
    assert row["status"] == status


def test_sampled_repositories_are_checked_too_and_each_only_once():
    picks = {"repos": {"small": 1, "large": 3}, "sample": [1, 2]}
    assert check_answers.to_check(picks) == [("small", 1), ("large", 3), ("sample", 2)]
