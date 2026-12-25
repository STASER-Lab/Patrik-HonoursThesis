import json
import time
from pathlib import Path

import pytest

from benchmark import check_answers
from benchmark.replay import derive, run, verify
from ingest.common import timed_reads
from ingest.load import build_bulk, index_bulk
from ingest.transform import build_records

from .factories import two_repos, write_gz


@pytest.mark.parametrize("cli", [build_records, derive])
def test_a_tier_with_a_repository_list_needs_repos(tmp_path, cli, capsys):
    for tier in ("10gb", "100gb", "1tb"):
        with pytest.raises(SystemExit):
            cli.main([str(tmp_path), "--tier", tier])
        assert f"select/{tier}.txt" in capsys.readouterr().err
    # Past the check, both commands stop because the folder has no hour files
    with pytest.raises(SystemExit, match="No .*json.gz files"):
        cli.main([str(tmp_path), "--tier", "dev"])
    (tmp_path / "ids.txt").write_text("10\n")
    repos = ["--repos", str(tmp_path / "ids.txt")]
    with pytest.raises(SystemExit, match="No .*json.gz files"):
        cli.main([str(tmp_path), "--tier", "10gb", *repos])


def test_each_tier_uses_only_its_own_folders(tmp_path, monkeypatch):
    """Tier a holds repositories 10 and 11, and tier b only 10"""
    monkeypatch.chdir(tmp_path)
    y24, window = two_repos()
    for folder, hour, events in (
        ("raw", "2024-01-10-10", y24),
        ("raw-2025", "2025-01-10-10", window),
    ):
        write_gz(Path("data", folder, f"{hour}.json.gz"), events)
    Path("b.txt").write_text("10\n")
    for tier, repos in (("a", []), ("b", ["--repos", "b.txt"])):
        assert build_records.main(["data/raw", "--tier", tier, *repos]) == 0
        assert build_bulk.main(["--tier", tier]) == 0
        assert derive.main(["data/raw-2025", "--tier", tier, *repos]) == 0

    assert {p.name for p in Path("data").iterdir()} == {"raw", "raw-2025", "a", "b"}
    for tier, n in (("a", 2), ("b", 1)):
        root = Path("data", tier)
        assert {p.name for p in root.iterdir()} == {"records", "bulk", "replay"}
        prs = (root / "records/pull_request.ndjson").read_text().splitlines()
        assert len(prs) == n
        bulk = json.loads((root / "bulk/s1/summary.json").read_text())
        assert bulk["entities"]["pull_request"]["docs"] == n
        replay = json.loads((root / "replay/s1/summary.json").read_text())
        assert replay["expected_counts"][f"s1-{tier}-pull_request"] == n


def test_commands_look_for_an_unbuilt_tier_in_its_own_folders(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    layout = ["--tier", "x", "--layout", "s1"]
    with pytest.raises(SystemExit, match="data/x/bulk/s1"):
        index_bulk.main(layout)
    for cli, argv, folder in (
        (run, layout, "data/x/replay/s1"),
        (check_answers, ["--tier", "x", "--repos", "10"], "data/x/records"),
        (verify, [*layout, "--combined", "c"], "data/x/records"),
    ):
        with pytest.raises(FileNotFoundError) as e:
            cli.main(argv)
        assert folder in str(e.value)


def test_time_spent_reading_is_measured_and_no_batch_is_lost():
    def slow():
        for i in range(3):
            time.sleep(0.02)
            yield i, []

    waited = [0.0]
    got = []
    for i, _ in timed_reads(slow(), waited):
        got.append(i)
        time.sleep(0.05)  # sending is not reading
    assert got == [0, 1, 2]
    assert 0.06 <= waited[0] < 0.15
