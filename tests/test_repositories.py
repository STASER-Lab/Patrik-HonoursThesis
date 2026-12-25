import pytest

from benchmark import repositories

from .factories import write_records


def _repo(rid, extra_comments=0):
    base = {"repo_id": rid, "author_is_bot": False}
    return {
        "issue": [
            {
                **base,
                "issue_key": f"{rid}/1",
                "author_id": 1,
                "created_at": "2024-01-01T00:00:00Z",
                "closed_at": "2024-01-03T00:00:00Z",
            }
        ],
        "pull_request": [
            {
                **base,
                "pr_key": f"{rid}/2",
                "author_id": 1,
                "created_at": "2024-01-02T00:00:00Z",
                "merged_at": "2024-01-03T00:00:00Z",
            },
            {
                **base,
                "pr_key": f"{rid}/3",
                "author_id": 4,
                "created_at": "2024-01-02T00:00:00Z",
                "merged_at": "2024-01-03T00:00:00Z",
            },
        ],
        "review": [
            {
                **base,
                "pr_key": f"{rid}/2",
                "author_id": 3,
                "submitted_at": "2024-01-02T01:00:00Z",
            },
            {
                **base,
                "pr_key": f"{rid}/3",
                "author_id": 3,
                "submitted_at": "2024-01-02T02:00:00Z",
            },
        ],
        "comment": [
            {
                **base,
                "parent_type": "issue",
                "parent_key": f"{rid}/1",
                "author_id": 2,
                "created_at": "2024-01-01T12:00:00Z",
            }
        ]
        * (1 + extra_comments)
        + [
            {
                **base,
                "parent_type": "pr",
                "parent_key": f"{rid}/2",
                "author_id": 2,
                "created_at": "2024-01-02T05:00:00Z",
                "body": "please test this",
            }
        ],
        "link": [
            {
                "repo_id": rid,
                "pr_key": f"{rid}/2",
                "issue_key": f"{rid}/1",
                "target_type": "issue",
            }
        ],
    }


@pytest.fixture
def records_dir(tmp_path):
    repos = [_repo(10), _repo(20, 5), _repo(30, 50), {**_repo(40, 500), "link": []}]
    for entity in ("issue", "pull_request", "comment", "review", "link"):
        write_records(tmp_path, entity, [r for repo in repos for r in repo[entity]])
    sizes = {10: 6, 20: 11, 30: 56, 40: 506}
    write_records(
        tmp_path,
        "repository",
        [{"repo_id": rid, "events": n} for rid, n in sizes.items()],
    )
    return tmp_path


def test_pick_repos_ranks_only_eligible(records_dir):
    picks = repositories.pick_repos("dev", records_dir)
    assert picks["repos"] == {"small": 10, "median": 20, "large": 30}
    assert picks["eligible"] == 3 and picks["sample"] == [10, 20, 30]


@pytest.mark.parametrize("buckets", [2, 7])
def test_buckets_pick_the_same_repositories(records_dir, buckets):
    before = sorted(p.name for p in records_dir.iterdir())
    one = repositories.pick_repos("dev", records_dir, buckets=1)
    assert repositories.pick_repos("dev", records_dir, buckets) == one
    assert sorted(p.name for p in records_dir.iterdir()) == before


def test_large_records_are_picked_from_in_buckets(records_dir, monkeypatch):
    assert repositories._bucket_count(records_dir) == 1
    monkeypatch.setattr(repositories, "BUCKET_BYTES", 1000)
    assert repositories._bucket_count(records_dir) > 1


def test_load_or_pick_saves_and_reuses(records_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(
        repositories, "REPOSITORIES_FILE", tmp_path / "repositories.json"
    )
    first = repositories.load_or_pick("repositories", records_dir)
    assert repositories.REPOSITORIES_FILE.exists()
    (records_dir / "link.ndjson").write_text("")
    assert repositories.load_or_pick("repositories", records_dir) == first
    with pytest.raises(ValueError):
        repositories.load_or_pick("repositories", records_dir, repick=True)


def test_larger_tiers_ask_about_the_10gb_repositories_and_their_own_largest(
    records_dir, tmp_path, monkeypatch
):
    monkeypatch.setattr(repositories, "REPOSITORIES_FILE", tmp_path / "saved.json")
    with pytest.raises(SystemExit, match="10gb"):
        repositories.load_or_pick("100gb", records_dir)
    first = repositories.load_or_pick("10gb", records_dir)
    # The same largest repository in both tiers is not timed twice
    assert repositories.load_or_pick("1tb", records_dir) == first
    bigger = [_repo(rid, n) for rid, n in ((10, 0), (20, 5), (30, 50), (50, 90))]
    for entity in ("issue", "pull_request", "comment", "review", "link"):
        write_records(records_dir, entity, [r for repo in bigger for r in repo[entity]])
    sizes = [{"repo_id": r, "events": r} for r in (10, 20, 30, 50)]
    write_records(records_dir, "repository", sizes)
    picks = repositories.load_or_pick("100gb", records_dir)
    assert picks["repos"] == {**first["repos"], "largest": 50}
    assert picks["sample"] == first["sample"]
